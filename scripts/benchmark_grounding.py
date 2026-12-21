"""Compare view_grounding.py with a trusted local Git revision on the same SQLite fixture.

Run python scripts/benchmark_grounding.py --baseline-ref 1b92127 from a checkout.
Only the grounding module changes. The shared database implementation, fixtures
and query inputs stay fixed. Raw outputs and samples are retained under build/.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import platform
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
MODULE = "src/cad_understanding/view_grounding.py"
MATRIX = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
CASES = ("mixed", "full", "polyline", "summary")
STAGES = ("primitive_overlays", "all_overlays", "region")


def _encode(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _baseline(root: Path, ref: str):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})

    commit = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode("ascii").strip()
    path = root / "baseline.py"
    path.write_bytes(git("show", f"{commit}:{MODULE}"))
    spec = importlib.util.spec_from_file_location("src.cad_understanding._baseline_grounding", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, commit


def _rows(case: str, count: int, vertices: int):
    if case == "polyline":
        points = [[x + 15, 200 + 50 * math.sin(0.2 * x), 0] for x in range(vertices)]
        return [
            {
                "handle": "A1",
                "type": "AcDbPolyline",
                "name": "Polyline",
                "layer": "B",
                "geometry": {"vertices": points, "closed": False},
                "bbox": [15, 150, 15 + vertices, 250],
            }
        ]
    rows = []
    for i in range(count):
        x, y = (i % 40) * 30 + 2, (i // 40) * 20 + 2
        rows.append(
            {
                "handle": f"{i + 1:X}",
                "type": "AcDbLine",
                "name": "Line",
                "layer": "A",
                "geometry": {"start": [x, y, 0], "end": [x + 22, y + 15, 0]},
                "bbox": [x, y, x + 22, y + 15],
            }
        )
    return rows


def _measure(db, calls: dict, root: Path, samples: int) -> dict:
    results = {}
    reference = None
    for label, fn in calls.items():
        with patch.object(db, "_conn", wraps=db._conn) as counted:
            warmup = _encode(fn())
        (root / f"{label}.json").write_bytes(warmup)
        if reference is None:
            reference = warmup
        if warmup != reference:
            raise RuntimeError(f"{root.name} differs. Inspect raw JSON at {root}.")
        results[label] = {"connections": counted.call_count, "samples_ms": []}
    for i in range(samples):
        order = list(calls)
        if i % 2:
            order.reverse()
        for label in order:
            before = time.perf_counter_ns()
            output = calls[label]()
            elapsed = time.perf_counter_ns() - before
            if _encode(output) != reference:
                raise RuntimeError(f"{root.name} changed during sample {i}.")
            results[label]["samples_ms"].append(elapsed / 1e6)
            del output
    for metrics in results.values():
        metrics["median_ms"] = statistics.median(metrics["samples_ms"])
    return {
        "complete_json_equal": True,
        "result_bytes": len(reference),
        "result_sha256": hashlib.sha256(reference).hexdigest(),
        "speedup": results["baseline"]["median_ms"] / results["current"]["median_ms"],
        **results,
    }


def _case(root, case, args, modules):
    from src.cad_database import CADDatabase

    root.mkdir()
    db = CADDatabase(str(root / "fixture.db"))
    rows = _rows(case, args.count, args.vertices)
    (root / "entities.json").write_bytes(_encode(rows))
    detail = "summary" if case in {"summary", "mixed"} else "full"
    if db.upsert_entities_batch(rows, topology_detail=detail) != len(rows):
        raise RuntimeError("Incomplete geometry fixture.")
    if case == "mixed":
        subset = [rows[i * len(rows) // 5] for i in range(5)]
        if db.upsert_entities_batch(subset, topology_detail="full") != len(subset):
            raise RuntimeError("Failed to add full topology to the mixed fixture.")
    extent = (0, 0, max(1280, args.vertices + 50), max(1000, math.ceil(args.count / 40) * 20))
    view = modules["current"]
    handles, boxes = view._visible_entity_bboxes(db, extent, MATRIX)
    if len(handles) != len(rows):
        raise RuntimeError("Not all fixture handles were visible.")
    items = view._overlay_items_for_granularity(db, handles, boxes, extent, MATRIX, "both")
    overlay, primitives, semantic, entities = items
    expected = {"summary": 0, "mixed": 15, "full": len(rows) * 3, "polyline": 2 * args.vertices - 1}
    if len(entities) != len(rows) or len(primitives) != expected[case]:
        raise RuntimeError("Unexpected entity or primitive count. Refusing to measure an incomplete fixture.")
    view._store_snapshot(
        db,
        {
            "snapshot_id": "fixture",
            "image": {"width": extent[2], "height": extent[3]},
            "world_to_pixel": MATRIX,
            "pixel_to_world": MATRIX,
            "entity_screen_bboxes": boxes,
            "overlay_items": overlay,
            "primitive_overlay_items": primitives,
            "semantic_overlay_items": semantic,
            "entity_overlay_items": entities,
        },
    )
    query = [25, 175, 47, 225] if case == "polyline" else [24, 14, 36, 30]

    def invoke(module, stage):
        if stage == "primitive_overlays":
            return module._build_primitive_overlay_items(db, entities, extent, MATRIX)
        if stage == "all_overlays":
            return module._overlay_items_for_granularity(db, handles, boxes, extent, MATRIX, "both")
        return module.ground_vlm_region("fixture", query, 10, database=db)

    results = {
        "entities": len(entities),
        "primitives": len(primitives),
        "query": query,
        "input_sha256": hashlib.sha256(_encode(rows)).hexdigest(),
    }
    for stage in args.stages:
        if stage == "primitive_overlays" and not primitives:
            results[stage] = {"skipped": "Summary-only scans do not contain primitive overlays."}
            continue
        (root / stage).mkdir()
        calls = {name: lambda module=module: invoke(module, stage) for name, module in modules.items()}
        stats = _measure(db, calls, root / stage, args.samples)
        if stage == "region":
            result = json.loads((root / stage / "current.json").read_bytes())
            if not result["ok"] or not result["data"]["candidates"]:
                raise RuntimeError("No region candidates returned.")
            stats["candidate_count"] = len(result["data"]["candidates"])
        results[stage] = stats
        print(f"{case} {stage} {stats['speedup']:.2f}x", flush=True)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-ref", default="1b92127", help="Trusted local Git commit to import")
    parser.add_argument("--cases", nargs="+", choices=CASES, default=list(CASES))
    parser.add_argument("--stages", nargs="+", choices=STAGES, default=list(STAGES))
    parser.add_argument("--count", type=int, default=60, help="Visible line count")
    parser.add_argument("--vertices", type=int, default=40, help="Vertex count for polyline")
    parser.add_argument("--samples", type=int, default=3)
    args = parser.parse_args()
    if args.samples < 1 or not 5 <= args.count <= 100000 or args.vertices < 24:
        parser.error("Use 1+ samples, 5 to 100000 lines, and at least 24 vertices.")
    if len(set(args.cases)) != len(args.cases) or len(set(args.stages)) != len(args.stages):
        parser.error("List each case and stage only once.")
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="grounding-", dir=build))
    print(f"Benchmark files in {root}", flush=True)
    os.chdir(root)
    for key in list(os.environ):
        if key.startswith("CAD_MCP_"):
            del os.environ[key]
    os.environ.update(
        CAD_MCP_WORKSPACE_ROOT=str(root),
        CAD_MCP_LOG_PATH=str(root / "offline.log"),
        LOG_PATH=str(root / "offline.log"),
        CAD_MCP_RUN_LIVE="0",
    )
    sys.path.insert(0, str(ROOT))
    from src.cad_understanding import view_grounding

    baseline, commit = _baseline(root, args.baseline_ref)
    modules = {"baseline": baseline, "current": view_grounding}
    report = {
        "module": MODULE,
        "baseline_commit": commit,
        "baseline_sha256": hashlib.sha256((root / "baseline.py").read_bytes()).hexdigest(),
        "current_sha256": hashlib.sha256((ROOT / MODULE).read_bytes()).hexdigest(),
        "platform": f"{platform.system()} {platform.machine()}",
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "settings": vars(args),
        "method": "One untimed warm-up then alternating timed calls on the same SQLite fixture. Full ordered JSON equality on every invocation.",
        "cases": {name: _case(root / name, name, args, modules) for name in args.cases},
    }
    (root / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
