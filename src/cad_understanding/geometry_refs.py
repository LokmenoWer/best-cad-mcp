"""Versioned, read-only geometry references. No controller access or implicit re-binding."""
from __future__ import annotations

import math
import re
from typing import Annotated, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .common import current_scope, get_db
from .dimension_features import _pick
from .geometry_read import GeometrySnapshot, Unavailable
from .geometry_signatures import intersection, point, unit_axis
from .result import ToolResult, error_result, ok_result

NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
Id = Annotated[str, Field(min_length=1, max_length=256)]
Handle = Annotated[str, Field(pattern=r"^[A-Za-z0-9]{1,64}$")]
MAX_REFS = 256


class GeometryRef(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)
    kind: Literal["geometry_ref"]
    version: Literal[1]
    drawing_id: Id
    scan_id: Id
    snap: Literal["entity", "start", "end", "center", "min", "max", "radius", "length", "intersection"]
    expected_type: Id | None = None
    handle: Handle | None = None
    primitive_key: str | None = Field(default=None, pattern=r"^([Ee](0|[1-9][0-9]{0,5})|[Cc]0)$")
    annotation_id: Id | None = None
    feature: Id | None = None
    bindings: dict[Id, Handle] | None = Field(default=None, min_length=1, max_length=256)
    binding_id: Id | None = None
    snapshot_id: Id | None = None
    overlay_id: Id | None = None
    axis: list[float] | None = None
    intersection: list[Id] | None = Field(default=None, min_length=2, max_length=2)

    @field_validator("version", mode="before")
    @classmethod
    def integer_version(cls, v):
        if type(v) is not int:
            raise ValueError("Expected integer version 1.")
        return v

    @field_validator("axis", mode="before")
    @classmethod
    def check_axis(cls, v):
        unit_axis(v)
        return v

    @model_validator(mode="after")
    def one_source(self):
        if any(getattr(self, k) is None for k in self.model_fields_set):
            raise ValueError("Omit unused fields instead of null.")
        if sum(x is not None for x in (self.handle, self.annotation_id, self.feature,
                                       self.snapshot_id, self.intersection)) != 1:
            raise ValueError("Choose exactly one source.")
        if self.primitive_key and not self.handle:
            raise ValueError("An edge key needs a parent handle.")
        if bool(self.snapshot_id) != bool(self.overlay_id):
            raise ValueError("Provide both snapshot_id and overlay_id.")
        if bool(self.feature) != bool(self.bindings) or bool(self.feature) != bool(self.binding_id):
            raise ValueError("Provide feature, bindings and binding_id together.")
        if self.bindings and (self.feature not in self.bindings
                              or len(set(h.upper() for h in self.bindings.values())) != len(self.bindings)):
            raise ValueError("Provide a unique existing feature binding.")
        if (self.snap in ("min", "max")) != bool(self.axis):
            raise ValueError("Provide an XY axis only for min or max.")
        if bool(self.intersection) != (self.snap == "intersection") or bool(self.expected_type) == bool(self.intersection):
            raise ValueError("Supply expected_type for native targets or two named segments for intersection.")
        return self


class Resolution(TypedDict, total=False):
    status: Literal["valid", "rebound", "ambiguous", "stale", "missing"]
    source: dict
    evidence: dict
    candidates: list
    value_kind: Literal["point", "handle", "length"]
    value: str | list[float] | float
    reason: str
    next_action: str


def _target(reader, ref):
    from .workflow import feature_binding_id

    if ref.drawing_id != reader.scope["drawing_id"]:
        raise Unavailable("Drawing unavailable.", "missing")
    if not reader.complete or ref.scan_id != reader.scan["scan_id"]:
        raise Unavailable("A current complete replacement scan is required.")
    if ref.feature:
        if feature_binding_id(reader.db, ref.bindings) != ref.binding_id:
            raise Unavailable("Feature binding unavailable.", "missing")
        return ref.bindings[ref.feature].upper(), None
    if ref.annotation_id:
        return reader.annotation(ref.annotation_id)
    if ref.snapshot_id:
        return reader.overlay(ref.snapshot_id, ref.overlay_id)
    if ref.handle:
        return ref.handle.upper(), ref.primitive_key.lower() if ref.primitive_key else None
    return None


def _resolve(reader, ref, handle, key) -> Resolution:
    facts = reader.evidence(handle, key)
    if facts["type"] != ref.expected_type:
        raise Unavailable("Native type differs from expected_type.")
    snap = ref.snap
    source = {"handle": handle, "snap": snap}
    if key:
        source["primitive_key"] = key
    for field in ("annotation_id", "feature", "binding_id", "snapshot_id", "overlay_id"):
        if value := getattr(ref, field):
            source[field] = value
    if snap == "entity":
        if key:
            raise Unavailable("An edge is not an independently editable entity.")
        kind, value = "handle", handle
    elif snap in ("radius", "length"):
        if snap not in facts or key and snap == "radius" and key != "c0":
            raise Unavailable("The requested length is unavailable.")
        kind, value = "length", facts[snap]
        if not math.isfinite(value) or value <= 0:
            raise Unavailable("Invalid length.")
    elif key and "segment" in facts and snap in ("start", "end"):
        kind, value = "point", facts[snap]
    else:
        axis = unit_axis(ref.axis) if ref.axis else (1, 0)
        kind, value = "point", point(_pick(facts, snap, axis))
    return {"status": "valid", "value_kind": kind, "value": value, "source": source,
            "evidence": facts, "candidates": []}


def _cross(ref, results) -> Resolution:
    pair = [results[name] for name in ref.intersection]
    for entry in pair:
        if entry["status"] != "valid":
            raise Unavailable(entry["reason"], entry["status"] if entry["status"] != "rebound" else "stale")
        if entry["value_kind"] == "length":
            raise Unavailable("Intersection requires segments, not lengths.")
    facts = [entry["evidence"] for entry in pair]
    return {"status": "valid", "value_kind": "point", "value": intersection(*facts),
            "source": {"intersection": ref.intersection}, "evidence": {"segments": ref.intersection}, "candidates": []}


def _batch(reader, refs):
    results, targets = {}, {}
    for name, ref in refs.items():
        try:
            if target := _target(reader, ref):
                targets[name] = target
        except Unavailable as exc:
            results[name] = exc.result
    reader.prime(h for h, _ in targets.values())
    for name, (handle, key) in targets.items():
        try:
            results[name] = _resolve(reader, refs[name], handle, key)
        except Unavailable as exc:
            results[name] = exc.result
        except ValueError as exc:
            results[name] = Unavailable(str(exc)).result
    for name, ref in refs.items():
        if ref.intersection and name not in results:
            try:
                results[name] = _cross(ref, results)
            except Unavailable as exc:
                results[name] = exc.result
            except ValueError as exc:
                results[name] = Unavailable(str(exc)).result
    return results


def resolve_geometry_refs(geometry_refs: dict, database=None) -> ToolResult:
    """Format failures are errors. Individual unavailable sources never yield executable values."""
    refs, errors = {}, []
    if not isinstance(geometry_refs, dict) or not 1 <= len(geometry_refs) <= MAX_REFS:
        errors.append({"path": "geometry_refs", "message": f"Expected 1 to {MAX_REFS} named references."})
    else:
        for name, value in geometry_refs.items():
            if not isinstance(name, str) or not NAME.fullmatch(name):
                errors.append({"path": "geometry_refs", "message": "Expected an identifier up to 64 characters."})
                continue
            try:
                refs[name] = GeometryRef.model_validate(value)
            except ValidationError as exc:
                for e in exc.errors(include_input=False, include_url=False):
                    errors.append({"path": ".".join(["geometry_refs", name, *map(str, e["loc"])]), "message": e["msg"]})
        for name, ref in refs.items():
            if ref.intersection and any(n not in refs or refs[n].intersection for n in ref.intersection):
                errors.append({"path": f"geometry_refs.{name}.intersection", "message": "Use two named native segments."})
    if errors:
        return error_result("Invalid geometry references.", data={"errors": errors, "valid": False})
    db = get_db(database)
    with db._conn() as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        reader = GeometrySnapshot(db, conn)
        results = _batch(reader, refs)
        if reader.scope != current_scope(db):
            return error_result("The drawing context changed. Resolve again.", data={"valid": False})
    return ok_result("Resolved against one SQLite snapshot.", data={
        "results": results, "valid": all(item["status"] == "valid" for item in results.values()),
        "workspace_id": reader.scope["workspace_id"], "drawing_id": reader.scope["drawing_id"],
        "scan_id": reader.scan.get("scan_id"), "units": "drawing_units",
    })
