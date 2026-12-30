"""Opt-in CADPlan compilation. Source syntax never reaches a native operation."""
from __future__ import annotations

from dataclasses import dataclass, field
import hmac
import json
import math
import secrets

from src.cad_database import make_drawing_id

from .common import current_scope
from .dimension_features import projected_span
from .geometry_refs import resolve_geometry_refs
from .geometry_signatures import MAX_COORD, TOL, edge_signature, matches, point, signature, unit_axis
from .plan_contract import InvalidPlan, finite_number
from .plan_graph import native_access
from .plan_parameters import Parameters

_REVIEW_KEY = secrets.token_bytes(32)
_SLOTS = {
    "draw_line": {"start": "point", "end": "point"},
    "draw_circle": {"center": "point", "radius": "length"},
    "move_entity": {"handle": "handle", "from_point": "point", "to_point": "point"},
    "add_linear_dimension": {"first": "point", "second": "point"},
}


def _token(source, compiled, evidence):
    from src.cad_tools import query_tools

    db = query_tools.db
    ctx = db.get_context()
    scope = [str(db.db_path), ctx.workspace_root, current_scope(db), make_drawing_id(ctx.drawing_name, ctx.drawing_path)]
    payload = [scope, {k: v for k, v in source.items() if k != "review"}, compiled, evidence]
    try:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (ValueError, TypeError, RecursionError):
        raise InvalidPlan("plan", "Expected a finite JSON plan.") from None
    return hmac.digest(_REVIEW_KEY, raw, "sha256").hex()


def _dimension(slots, results, references, args, used):
    axis = unit_axis(slots.get("axis"))
    offset = slots.get("offset")
    if isinstance(offset, str) and offset in results and results[offset]["value_kind"] == "length":
        used.add(offset)
        offset = results[offset]["value"]
    if not finite_number(offset) or not TOL < abs(offset) <= MAX_COORD:
        raise ValueError("Use a finite, signed, nonzero dimension offset.")
    if "first" not in slots and "second" not in slots:
        raise ValueError("Use a first or second feature for an aligned dimension.")
    picks, entities, points = [], {}, []
    for i, slot in enumerate(("first", "second"), 1):
        if slot not in slots:
            points.append(point([args.pop(f"x{i}", None), args.pop(f"y{i}", None), args.pop(f"z{i}", 0)]))
            continue
        name = slots[slot]
        result = results[name]
        origin = result["source"]
        if ("primitive_key" in origin or origin.get("snap") not in ("start", "end", "center", "min", "max")):
            raise ValueError("This pick cannot be represented as an exact native dimension feature.")
        if origin["snap"] in ("min", "max") and math.dist(axis, unit_axis(references[name]["axis"])) > 1e-8:
            raise ValueError("Extremum and dimension axes must agree.")
        handle = origin["handle"]
        picks.append({"handle": handle, "snap": origin["snap"]})
        points.append(result["value"])
        entities[handle] = result["evidence"]
    first, second = points
    dx, dy = axis
    span = dx*(second[0]-first[0]) + dy*(second[1]-first[1])
    if span <= TOL or abs(first[2]-second[2]) > TOL:
        raise ValueError("Expected coplanar points with positive projected span in the given order.")
    end = point([first[0]+dx*span, first[1]+dy*span, first[2]])
    text = point([first[0]+dx*span/2-dy*offset, first[1]+dy*span/2+dx*offset, first[2]])
    if len(picks) == 2:
        projected_span([first, end], picks, entities)
    elif math.dist(end, second) > TOL:
        raise ValueError("A mixed dimension must use exact aligned origins.")
    return {"x1": first[0], "y1": first[1], "x2": end[0], "y2": end[1],
            "z1": first[2], "z2": end[2], "text_x": text[0], "text_y": text[1], "text_z": text[2],
            **({"feature_refs": picks} if len(picks) == 2 else {})}


def _compile_slots(step, references, results, used):
    args, slots, op = dict(step.get("args", {})), step["ref_args"], step.get("op")
    allowed = _SLOTS.get(op)
    dimension = op == "add_linear_dimension"
    if not slots or not allowed or slots.keys() - allowed.keys() - ({"axis", "offset"} if dimension else set()):
        raise ValueError("Use nonempty named reference slots on a supported operation.")
    for slot in allowed.keys() & slots.keys():
        name = slots[slot]
        if not isinstance(name, str) or name not in results or results[name]["value_kind"] != allowed[slot]:
            raise ValueError(f"{slot} requires a named {allowed[slot]} reference.")
        item = results[name]
        value = item["value"]
        used.update(item["source"].get("intersection", [name]))
        if dimension:
            continue
        if slot in ("start", "end", "center"):
            fields = [f"{slot}_{coordinate}" for coordinate in "xyz"]
            if args.keys() & set(fields):
                raise ValueError(f"Do not supply both {slot} coordinates and a reference.")
            if slot == "center" and value[2] != 0:
                raise ValueError("draw_circle cannot represent a nonzero Z center.")
            args.update(zip(fields, value[:3 if value[2] else 2]))
        elif slot in args:
            raise ValueError(f"Duplicate value for {slot}.")
        else:
            args[slot] = value
    if dimension:
        derived = _dimension(slots, results, references, args, used)
        if args.keys() & derived.keys() or "feature_refs" in args:
            raise ValueError("Dimension origin, text and feature slots cannot be supplied twice.")
        args.update(derived)
    return {**{k: v for k, v in step.items() if k != "ref_args"}, "args": args}


@dataclass
class Compilation:
    source: dict
    native: dict
    geometry: dict
    reads: list[set[str]]
    token: str
    parameters: dict | None
    invalid: dict[str, str] = field(default_factory=dict)

    def diagnostics(self):
        result = {"geometry": self.geometry} if self.geometry else {}
        if self.parameters:
            result["parameter_report"] = self.parameters
        return result

    def handles(self, index=None):
        names = set().union(*self.reads) if index is None else self.reads[index]
        return sorted({self.geometry["results"][n]["source"]["handle"] for n in names})

    def validate_sources(self):
        changed = set()
        for i, (_, writes) in enumerate(native_access(self.native)):
            if changed.intersection(self.handles(i)):
                raise InvalidPlan(f"steps[{i}].ref_args", "An earlier edit changes a source. Split the plan and rescan.")
            changed.update(writes)

    def reviewed(self):
        return {**self.source, "review": self.token}

    def verify_revision(self, scans):
        from src.cad_tools import query_tools

        if not self.geometry:
            return
        if scans:
            previous = scans[0]["previous_scan_id"]
        else:
            scan = query_tools.db.get_scan_state()
            previous = scan.get("scan_id") if scan.get("complete") and not scan.get("stale") else None
        if previous != self.geometry["scan_id"]:
            self.invalid.update({n: "revision_changed" for n in set().union(*self.reads)})
            raise ValueError("The reviewed scan changed. Rescan and preview again.")

    def verify_native(self, index=None):
        from src.cad_tools import query_tools

        handles = self.handles(index)
        if not handles:
            return
        names = sorted(set().union(*self.reads) if index is None else self.reads[index])
        self.invalid.update({n: "unavailable" for n in names})
        scan = query_tools.ctrl.scan_model_space(max_entities=len(handles), handles=handles,
                                                 detail_level="standard", include_bounding_boxes=False)
        rows = scan.get("entities", [])
        if scan.get("success") is False or len(rows) != len(handles) or any("error" in r for r in rows):
            raise ValueError("Native sources could not be verified. Rescan and preview again.")
        actual = {r["handle"].upper(): signature(query_tools._scan_entity_record(r)) for r in rows}
        for name in names:
            expected = self.geometry["results"][name]["evidence"]
            observed = actual.get(expected["handle"])
            if observed and "primitive_key" in expected:
                observed = edge_signature(observed, expected["primitive_key"])
            if not matches(expected, observed):
                self.invalid[name] = "geometry_changed"
            else:
                self.invalid.pop(name, None)
        if self.invalid:
            raise ValueError(f"Source {next(iter(self.invalid))} changed. Rescan and preview again.")

    def output_checks(self, index, args, handles):
        op = self.native["steps"][index]["op"]
        if (not self.reads[index] and not self.parameters) or op not in ("draw_line", "draw_circle"):
            return []
        if len(handles) != 1:
            raise ValueError("Expected one native output handle.")
        values = {}
        if op == "draw_line":
            values["entity_type"] = "AcDbLine"
            for side in ("start", "end"):
                values[side+"_point"] = [args.get(f"{side}_{axis}", 0) for axis in "xyz"]
        else:
            values.update(entity_type="AcDbCircle", center=[args["center_x"], args["center_y"], 0],
                          radius=args["radius"])
        if args.get("layer"):
            values["layer"] = args["layer"]
        return [{"type": k, "target": handles[0], "value": v} for k, v in values.items()]


def compile_plan(source: dict) -> Compilation:
    from src.cad_tools import query_tools

    replan = "replan" in source
    if replan:
        from .workflow_recovery import valid_replan

        if not valid_replan(source, query_tools.db):
            raise InvalidPlan("replan", "Proposal or session changed. Inspect the receipt and recompile the goal.")
    elif source.get("design_snapshot") or source.get("drawing_scope"):
        raise InvalidPlan("geometry_refs", "Do not mix different drawing guard formats.")
    if source["units"] != "drawing_units":
        raise InvalidPlan("units", "References use drawing_units.")
    names = set(source["variables"]) | set(source["bindings"])
    names.update(step["save_as"].strip().lstrip("$") for step in source["steps"] if step.get("save_as"))
    references = source.get("geometry_refs", {})
    if isinstance(references, dict) and names.intersection(references):
        raise InvalidPlan("geometry_refs", "Names must be distinct from variables, outputs and feature bindings.")
    geometry = {}
    if "geometry_refs" in source or any("ref_args" in step for step in source["steps"]):
        resolved = resolve_geometry_refs(references, query_tools.db)
        if not resolved["ok"]:
            invalid = InvalidPlan("geometry_refs", resolved["message"])
            invalid.result = resolved
            raise invalid
        geometry = resolved["data"]
    results = geometry.get("results", {})
    for name, item in results.items():
        if item["status"] != "valid":
            raise InvalidPlan(f"geometry_refs.{name}", item["reason"], geometry=geometry)
    parameters = None
    if "parameters" in source or "derived" in source:
        parameters = Parameters(source, names.union(results), results)
    steps, reads = [], []
    for i, step in enumerate(source["steps"]):
        used = set()
        if parameters:
            step = parameters.substitute(i, step, used)
        if "ref_args" in step:
            try:
                step = _compile_slots(step, references, results, used)
            except ValueError as exc:
                raise InvalidPlan(f"steps[{i}].ref_args", str(exc)) from exc
        reads.append(used)
        steps.append(step)
    if not any(reads) and (geometry or not parameters) and not replan:
        raise InvalidPlan("geometry_refs", "Use the references in at least one step.")
    report = parameters.report() if parameters else None
    native = {k: v for k, v in source.items() if k not in ("geometry_refs", "review", "parameters", "derived")}
    native["steps"] = steps
    token = _token(source, native, geometry)
    if "review" in source and (not isinstance(source["review"], str) or not source["review"].isascii()
                               or not hmac.compare_digest(token, source["review"])):
        raise InvalidPlan("review", "The source, plan or review scope changed. Preview the original request again.")
    return Compilation(source, native, geometry, reads, token, report)
