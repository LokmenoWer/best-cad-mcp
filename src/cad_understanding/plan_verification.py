"""Readback and fresh, same-document validation inside a CADPlan undo group."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any

from src.com_errors import classify_com_error
from src.document_scope import check_document
from src.operation_result import failure_message
from .plan_contract import POINT_CONDITIONS, finite_number, valid_circle, valid_dimension_text, valid_point


class NewHighSeverity(RuntimeError):
    """A validation failure for which the plan has an independent rollback policy."""


def _point_matches(actual: Any, expected: Any, tolerance: float) -> bool:
    if not valid_point(actual) or not valid_point(expected):
        return False
    first, second = list(actual), list(expected)
    first += [0.0] * (3 - len(first))
    second += [0.0] * (3 - len(second))
    return math.dist(first, second) <= tolerance


def _matches(kind: str, actual: Any, expected: Any, tolerance: float) -> bool:
    if kind == "closed":
        return isinstance(actual, bool) and actual is expected
    if kind == "text_override":
        return valid_dimension_text(actual) and actual == expected
    if kind in {"layer", "entity_type"}:
        return isinstance(actual, str) and actual.casefold() == expected.casefold()
    if kind in POINT_CONDITIONS:
        return _point_matches(actual, expected, tolerance)
    if kind == "circle":
        return (
            valid_circle(actual)
            and valid_circle(expected)
            and all(_matches(k, actual[k], expected[k], tolerance) for k in ("layer", "center", "radius"))
            and ("normal" not in expected or _point_matches(actual.get("normal"), expected["normal"], 1e-8))
        )
    return finite_number(actual) and math.isclose(actual, expected, rel_tol=0, abs_tol=tolerance)


def capture_preserved(items: list[dict]) -> list[dict]:
    """Turn explicit protected properties into final native checks before the first write."""
    from src.cad_tools import query_tools

    checks = []
    for item in items:
        handle = item["target"]
        for kind in item["properties"]:
            actual = query_tools.ctrl.read_condition_value(handle, kind)
            if actual is None or not _matches(kind, actual, actual, 0):
                raise ValueError(f"Could not read protected property {kind} on {handle}.")
            checks.append({"target": handle, "type": kind, "value": actual, "tolerance": item.get("tolerance", 1e-6)})
    return checks


def check_condition(condition: dict) -> dict:
    from src.cad_tools import query_tools

    kind = condition["type"]
    target = condition["target"]
    handles = target if isinstance(target, list) else [target]
    try:
        if kind == "open_boundary":
            from .validators import open_boundary_signature

            scan = query_tools.ctrl.scan_model_space(max_entities=1, handles=handles, detail_level="standard",
                                                      include_bounding_boxes=False)
            records = scan.get("entities", [])
            if scan.get("success") is False or len(records) != 1 or "error" in records[0]:
                raise ValueError(scan.get("message") or "Could not read the boundary.")
            actual = open_boundary_signature(query_tools._scan_entity_record(records[0]))
            passed = actual is not None and actual == condition["value"]
            return {"ok": passed, "postcondition": condition, "actual": actual,
                    "reason": "Boundary matched." if passed else "Open boundary changed. Review before closing."}
        values = [query_tools.ctrl.read_condition_value(handle, kind) for handle in handles]
        for value in values:
            if isinstance(value, dict) and not (kind == "circle" and valid_circle(value)):
                raise ValueError(value.get("message", "No native value returned."))
        actual = values if isinstance(target, list) else values[0]
        if kind == "exists":
            passed = all(value is True for value in values)
        else:
            passed = _matches(kind, actual, condition["value"], condition.get("tolerance", 1e-6))
        return {
            "ok": passed,
            "postcondition": condition,
            "actual": actual,
            "reason": "native readback matched" if passed else "native readback mismatch",
        }
    except Exception as exc:
        return {"ok": False, "postcondition": condition, "reason": f"Native readback failed: {exc}",
                "com_error": classify_com_error(exc)}


def fresh_scan() -> str:
    from src.cad_tools import query_tools

    result = query_tools.scan_all_entities(
        max_entities=100000,
        detail_level="standard",
        topology_detail="summary",
        clear_understanding=False,
        require_complete=True,
    )
    error = failure_message(result)
    if error:
        raise RuntimeError(error)
    return result


def _scan_receipt(scan: str) -> dict:
    from src.cad_tools import query_tools
    receipt = getattr(scan, "fields", {}).get("scan")
    if not receipt or not receipt.get("complete") or query_tools.db.get_scan_state() != receipt:
        raise RuntimeError("The drawing changed before verification. Restart with a fresh scan.")
    return receipt


def _snapshot(scan: str, annotation_boxes: list[dict]) -> tuple[dict, set[str]]:
    from src.cad_tools import query_tools
    from .constraints import extract_dimension_constraints
    from .validators import validate_geometry

    database = query_tools.db
    receipt = _scan_receipt(scan)
    # Refresh dimension bindings from current native geometry, without rebuilding
    # every possible geometric pair or deleting historical snapshots and traces.
    constraints = extract_dimension_constraints(database)
    if not constraints["ok"]:
        raise RuntimeError(constraints["message"])
    result = validate_geometry(database=database, active_document=query_tools.ctrl.get_document_info(),
                               annotation_boxes=annotation_boxes)
    if not result["ok"]:
        raise RuntimeError(result["message"])
    if database.get_scan_state() != receipt:
        raise RuntimeError("The drawing changed during verification. Discarded the comparison.")
    report = result["data"]["validation_report"]
    high = {issue["issue_id"] for issue in report["issues"] if issue["severity"] in {"high", "critical"}}
    if not report["passed"] and not high:
        raise RuntimeError("Validation did not pass and provided no comparable issue IDs.")
    return result, high


@dataclass
class PlanVerification:
    baseline: set[str] = field(default_factory=set)
    checks: list[dict] = field(default_factory=list)
    artifacts: dict = field(default_factory=dict)
    scan_attempts: int = 0
    scans: list[dict] = field(default_factory=list)

    def _record_scan(self, scan: str, start: float, step_id: str | None = None) -> None:
        # OperationText becomes a plain string on the wire. Preserve the version
        # and counts for every scan, including the pre-write baseline.
        receipt = getattr(scan, "fields", {}).get("scan") or {}
        self.scans.append({
            "phase": "baseline" if step_id is None else "after_step",
            "step_id": step_id,
            "elapsed_ms": round((perf_counter() - start) * 1000, 2),
            **{key: receipt.get(key) for key in (
                "drawing_id", "scan_id", "previous_scan_id", "cache_hit", "total_available", "entity_count_delta",
            )},
        })

    def capture_baseline(self, annotation_boxes: list[dict] | None) -> None:
        start = perf_counter()
        scan = fresh_scan()
        self._record_scan(scan, start)
        if annotation_boxes is not None:
            _, self.baseline = _snapshot(scan, annotation_boxes)

    def scan(self, step_id: str) -> str:
        """Only the read-only scan can be repeated. Never reenter the step."""
        from src.cad_tools import query_tools

        ctrl = query_tools.ctrl
        start = perf_counter()
        self.scan_attempts = 1
        try:
            scan = fresh_scan()
        except Exception as exc:
            if not classify_com_error(exc)["retryable"] or not ctrl._wait_quiescent(timeout=2.0):
                raise
            check_document(ctrl._active_document())
            self.scan_attempts = 2
            scan = fresh_scan()
        _scan_receipt(scan)
        self._record_scan(scan, start, step_id)
        return scan

    def check(self, step_id: str, scan: str, annotation_boxes: list[dict]) -> None:
        result, high = _snapshot(scan, annotation_boxes)
        self.artifacts.update(rescan=scan, validation=result)
        new_high = sorted(high - self.baseline)
        self.checks.append({"step_id": step_id, "high_count": len(high), "new_high_ids": new_high})
        if new_high:
            raise NewHighSeverity(f"Validation found {len(new_high)} new high/critical issues after {step_id}.")

    def summary(self) -> dict:
        return {
            "baseline_high_count": len(self.baseline),
            "new_high_ids": self.checks[-1]["new_high_ids"] if self.checks else [],
            "checks": self.checks,
            "scans": self.scans,
        }
