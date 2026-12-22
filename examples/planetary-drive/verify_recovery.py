"""Replay every partial P-018 resize offline using the distributed DXF pair.

No connection to AutoCAD. The workflow receives real DXF centers, radii,
layers and normals. Other geometry is excluded from this controlled experiment.
"""

from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import sys
import tempfile

import ezdxf

from model import SPEC
from verify_dxf import require, verify

FOLDER = Path(__file__).resolve().parent
sys.path.insert(0, str(FOLDER.parents[1]))
from src.cad_database import CADDatabase  # noqa: E402
from src.cad_understanding.plan import dry_run_cad_plan  # noqa: E402
from src.cad_understanding.workflow import compile_cad_workflow  # noqa: E402
from src.cad_understanding.workflow_refs import WorkflowReferences  # noqa: E402
from src.scan_state import ScanPage  # noqa: E402


def read(path):
    circles = {}
    for entity in ezdxf.readfile(path).modelspace().query("CIRCLE"):
        props = entity.dxf
        if props.layer == SPEC["layer"]:
            circles[props.handle] = {
                "handle": props.handle,
                "type": "AcDbCircle",
                "layer": props.layer,
                "geometry": {"center": list(props.center), "normal": list(props.extrusion), "radius": props.radius},
            }
    return circles


def publish(db, rows, *, partial=False):
    n = len(rows)
    scan = ScanPage(n + int(partial), 0, n, n, {}, "replace")
    require(db.upsert_entities_batch(list(rows.values()), derive_topology=False, scan=scan) == n, "Scan failed")


def experiment(directory):
    paths = [FOLDER / f"orbit-{suffix}.DXF" for suffix in ("09", "10")]
    checked = verify(*paths)
    changed = checked["changed_handles"]
    old, new = (read(path) for path in paths)
    require(old.keys() == new.keys() and len(old) == 11 and len(changed) == 8, "Unexpected layout")
    db = CADDatabase(str(directory / "recovery.db"))
    db.configure_context(workspace_id="p018-study")
    db.activate_drawing("rehearsal.dwg", str(directory / "rehearsal.dwg"))
    publish(db, old)
    origin = compile_cad_workflow(SPEC, database=db)
    require(origin["ok"] and origin["data"]["status"] == "satisfied", origin)
    ownership = {key: origin["data"][key] for key in ("bindings", "binding_id")}
    target = {**SPEC, "hole_diameter": 10}
    cases = 1 << len(changed)
    remaining = Counter()
    skipped = protected = replay_errors = direct_writes = direct_errors = 0
    refs = WorkflowReferences()
    sizes = []

    def byte_size(value):
        return len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode())

    plans = []
    for mask in range(cases):
        finished = {h for i, h in enumerate(changed) if mask & (1 << i)}
        current = {h: new[h] if h in finished else old[h] for h in old}
        publish(db, current)
        # Removing the original identity map should prevent guesses on the shared layer.
        unbound = compile_cad_workflow(target, database=db)
        if unbound["ok"]:
            require(len(finished) == 8 and unbound["data"]["status"] == "satisfied", unbound)
        else:
            require(len(finished) < 8 and "Unmatched circles" in unbound["message"], unbound)
            skipped += 1

        result = compile_cad_workflow(target, database=db, **ownership)
        require(result["ok"], result)
        delta = result["data"]
        steps = (delta["plan"] or {}).get("steps", [])
        expected = set(changed) - finished
        planned = [s["args"]["handle"] for s in steps]
        require(len(planned) == len(expected) and set(planned) == expected, (mask, planned))
        plans.append(" ".join(planned))
        require(delta["bindings"] == ownership["bindings"], delta)
        untouched = {ownership["bindings"][name] for name in delta["changes"]["keep"]}
        require(untouched == set(current) - expected, untouched)
        if steps:
            plan = delta["plan"]
            require({s["target"] for s in plan["preserve"]} == untouched, "Unexpected preserved circles.")
            ref = refs.remember(db, plan)
            restored = refs.resolve(db, ref)
            preview = dry_run_cad_plan(plan)
            require(restored == plan and preview["ok"] and preview == dry_run_cad_plan(restored), mask)
            sizes.append((byte_size(plan), byte_size(ref)))
        require(delta["step_count"] == len(expected) and (delta["status"] == "satisfied") == (not expected), delta)
        remaining[len(steps)] += 1
        protected += len(untouched)
        for s in steps:
            args = s["args"]
            h = args["handle"]
            circle = current[h]["geometry"]
            require(s["op"] == "scale_entity" and args["base_point"] == circle["center"], args)
            require(math.isclose(circle["radius"] * args["scale"], new[h]["geometry"]["radius"], abs_tol=1e-9), args)

        # Two arithmetic controls use the same known handles. Neither invokes a script engine.
        for h in changed:
            r = current[h]["geometry"]["radius"]
            desired = new[h]["geometry"]["radius"]
            replay_errors += not math.isclose(r * target["hole_diameter"] / SPEC["hole_diameter"], desired)
            set_radius = not math.isclose(r, desired)
            direct_writes += set_radius
            direct_errors += not math.isclose(desired if set_radius else r, desired)

    require(sum(remaining.values()) == cases, "Missing state")
    total = sum(count * n for count, n in remaining.items())
    require(total == direct_writes == replay_errors == cases * len(changed) // 2, "Unexpected control counts")
    failures = {}

    def refusal(name, rows, expected, *, partial=False):
        publish(db, rows, partial=partial)
        result = compile_cad_workflow(target, database=db, **ownership)
        require(not result["ok"] and expected in result["message"], result)
        failures[name] = result["message"]

    first = changed[0]
    shifted_layer = {**old, first: {**old[first], "layer": "OTHER"}}
    tilted = {**old[first], "geometry": {**old[first]["geometry"], "normal": [1, 0, 0]}}
    overlap = {**new[first], "handle": "FFF01"}
    refusal("partial_scan", old, "complete replacement scan", partial=True)
    refusal("tilted_circle", {**old, first: tilted}, "world XY plane")
    refusal("different_layer", shifted_layer, "requested layer")
    refusal("occupied_target", {**old, overlap["handle"]: overlap}, "already occupies")
    db.activate_drawing("another.dwg", str(directory / "another.dwg"))
    refusal("other_drawing_same_handles", old, "different drawing")
    return {
        "scope": "Offline compilation on the eleven end-cover circles. Arithmetic controls, no native writes.",
        "sources_sha256": {p.name: sha256(p.read_bytes()).hexdigest() for p in paths},
        "handles": changed,
        "test_states": cases,
        "remaining_steps_histogram": dict(sorted(remaining.items())),
        "with_bindings": {"exact_plans": cases, "total_writes": total, "untouched_features": protected},
        "compact": {
            "scope": "Minified UTF-8 JSON for the plan value only, workspace_id=p018-study. No MCP framing.",
            "exact_plan_and_preview_matches": len(sizes),
            "inline_bytes_first_plan": sizes[0][0],
            "reference_bytes_first_plan": sizes[0][1],
            "total_inline_bytes": sum(row[0] for row in sizes),
            "total_reference_bytes": sum(row[1] for row in sizes),
        },
        "without_bindings": {"refused": skipped, "satisfied": cases - skipped},
        "fixed_ratio_replay": {"total_writes": cases * len(changed), "wrong_radii": replay_errors},
        "compare_then_set_radius": {"total_writes": direct_writes, "wrong_radii": direct_errors},
        "plan_key": "Index is an eight-bit mask. Bit i marks handles[i] done. Values list scale targets in plan order.",
        "scale_targets_by_mask": plans,
        "additional_refusals": failures,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="p018-recovery-") as tmp:
        os.environ["CAD_MCP_WORKSPACE_ROOT"] = tmp
        report = experiment(Path(tmp))
    content = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        with args.output.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
    print(content, end="")


if __name__ == "__main__":
    main()
