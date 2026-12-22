"""Compare complete dimension binding responses from two trusted local source trees.

Example: python scripts/benchmark_dimension_binding.py --baseline PATH --output results.json
PATH must contain src/ and pyproject.toml. The benchmark imports Python from it.
To replay a drawing, pass --drawing-ir FILE from a complete export_drawing_ir
with the entities section and include_raw=true. Keep that source export private.
Use --dimension-handle to time one native annotation against that same complete
drawing. The batch and single-object tools have distinct response schemas.
No Git commands, downloads, MCP server or AutoCAD session are needed.
"""

from __future__ import annotations

import argparse
from functools import partial
import hashlib
import json
import os
import platform
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from unittest.mock import patch

CASES = ("native", "unassociated", "ambiguous", "stale", "ties")
MODULE = "src/cad_understanding/dimension_binding.py"


def fixture(case: str, circles: int, dimensions: int) -> list[dict]:
    """Stable native handles, shuffled numeric/lexical order, full topology."""
    rows = [
        {
            "handle": f"{i + 1:X}",
            "name": "Circle",
            "type": "AcDbCircle",
            "geometry": {"center": [i * 11, 0, 0], "radius": 5},
            "bbox": [i * 11 - 5, -5, i * 11 + 5, 5],
        }
        for i in range(circles)
    ]
    for i in range(dimensions):
        j = i % (circles - 1)
        x = j * 11
        geometry = {"measurement": 5, "text_override": "R5"}
        if case == "native":
            geometry["associated_handles"] = [rows[j]["handle"]]
        elif case == "ties":
            handles = [row["handle"] for row in rows[: min(circles, 16)]]
            geometry["associated_handles"] = [*reversed(handles), handles[0]]
        elif case == "ambiguous":
            x += 5.5
        else:
            geometry.update(center=[x, 0, 0], chord_point=[x + 5, 0, 0])
            if case == "stale":
                geometry["associated_handles"] = ["DELETED"]
        rows.append(
            {
                "handle": f"{i + circles + 1:X}",
                "name": "RadialDimension",
                "type": "AcDbRadialDimension",
                "geometry": geometry,
                "bbox": [x - 2, -2, x + 2, 2],
            }
        )
    return rows


def _encode(value: object) -> bytes:
    # Preserve field and list order, numeric types and every piece of evidence.
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def drawing_fixture(ir: dict) -> list[dict]:
    """Replay the native geometry in both databases without cached ranking results."""
    page = ir.get("sections", {}).get("entities", {})
    coverage = ir.get("quality", {}).get("coverage", {})
    items = page.get("items", [])
    if (
        not isinstance(items, list)
        or not 0 < len(items) <= 100000
        or coverage.get("scan", {}).get("complete") is not True
        or coverage["scan"].get("stale")
        or page.get("include_raw") is not True
        or page.get("offset") != 0
        or page.get("truncated") is not False
        or not len(items) == page.get("count") == page.get("total") == coverage.get("entities", {}).get("total")
    ):
        raise ValueError("Expected a complete unfiltered scan with include_raw=true and one page of entities.")
    rows = []
    handles = set()
    for item in items:
        handle = item["handle"]
        if not isinstance(handle, str) or not handle.strip() or handle.upper() in handles:
            raise ValueError("Missing or duplicate native handle.")
        if not isinstance(item["entity_type"], str) or not item["entity_type"]:
            raise ValueError("Missing native entity type.")
        handles.add(handle.upper())
        bbox = item["bbox"]
        row = {key: item[key] for key in ("handle", "layer", "color", "linetype", "visible", "geometry", "properties")}
        row["name"] = item["object_name"]
        row["type"] = item["entity_type"]
        row["bbox"] = None if bbox["min"] is None else [*bbox["min"], *bbox["max"]]
        rows.append(row)
    return rows


def _measure(database, bind, samples: int, output: Path) -> dict:
    connections = 0
    original = database._conn

    def counted():
        nonlocal connections
        connections += 1
        return original()

    with patch.object(database, "_conn", counted):
        first = bind(database)
    if not first["ok"]:
        raise RuntimeError("Warm-up failed.")
    reference = _encode(first)
    elapsed = []
    for _ in range(samples):
        before = time.perf_counter_ns()
        result = bind(database)
        elapsed.append(time.perf_counter_ns() - before)
        if _encode(result) != reference:
            raise RuntimeError("Repeated runs produced different complete ToolResults.")
        del result
    output.write_bytes(reference)
    return {
        "samples_ms": [t / 1e6 for t in elapsed],
        "median_ms": statistics.median(elapsed) / 1e6,
        "warmup_connections": connections,
        "result_sha256": hashlib.sha256(reference).hexdigest(),
    }


def _worker(settings: dict) -> None:
    source = Path(settings["source"])
    root = Path.cwd()
    sys.path.insert(0, str(source))
    from src.cad_database import CADDatabase
    from src.cad_understanding import dimension_binding

    if Path(dimension_binding.__file__).resolve() != (source / MODULE).resolve():
        raise RuntimeError("Unexpected source tree imported.")
    version = tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    info = {"version": version, "module_sha256": hashlib.sha256((source / MODULE).read_bytes()).hexdigest()}
    (root / "source.json").write_bytes(_encode(info))
    for case in settings["cases"]:
        rows = json.loads((root.parent / f"{case}.json").read_bytes())
        db = CADDatabase(str(root / f"{case}.sqlite"))
        db.configure_context(workspace_id="bench", drawing_name="fixture", thread_id="bench", conversation_id="bench")
        if db.upsert_entities_batch(rows, topology_detail="full") != len(rows):
            raise RuntimeError("Incomplete geometry fixture.")
        handle = settings.get("dimension_handle")
        bind = (
            partial(dimension_binding.bind_dimension_to_geometry, handle)
            if handle is not None
            else dimension_binding.bind_all_dimensions
        )
        result = _measure(db, bind, settings["samples"], root / f"{case}.result")
        (root / f"{case}.json").write_bytes(_encode(result))
        print(f"{settings['label']} {case} median {result['median_ms']:.3f} ms", file=sys.stderr, flush=True)


def _run(root: Path, label: str, source: Path, args: argparse.Namespace) -> dict:
    output = root / label
    output.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("CAD_MCP_")}
    env.update(
        CAD_MCP_WORKSPACE_ROOT=str(output),
        CAD_MCP_LOG_PATH=str(output / "benchmark.log"),
        CAD_MCP_RUN_LIVE="0",
        CAD_MCP_LOG_LEVEL="CRITICAL",
    )
    settings = {
        "source": str(source),
        "label": label,
        "samples": args.samples,
        "cases": args.cases,
        "dimension_handle": args.dimension_handle,
    }
    subprocess.run(
        [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker"],
        cwd=output,
        env=env,
        input=_encode(settings),
        check=True,
        stdout=subprocess.DEVNULL,
    )
    return json.loads((output / "source.json").read_bytes())


def _compare(root: Path, case: str, dimensions: int, handle: str | None = None) -> dict:
    original = (root / "baseline" / f"{case}.result").read_bytes()
    if original != (root / "current" / f"{case}.result").read_bytes():
        raise RuntimeError(f"{case} complete ToolResults differ. No speed comparison published.")
    data = json.loads(original)["data"]
    if handle is None:
        bindings, statuses = data["bindings"], data["status_counts"]
        expected_count = dimensions
    else:
        binding = data["binding"]
        if binding["dimension_handle"] != handle:
            raise RuntimeError("The returned dimension is not the requested annotation.")
        bindings, statuses = [binding], {binding["status"]: 1}
        expected_count = 1
    if len(bindings) != expected_count or any(not b["best_target"] for b in bindings):
        raise RuntimeError("Incomplete dimensional bindings.")
    stats = {label: json.loads((root / label / f"{case}.json").read_bytes()) for label in ("baseline", "current")}
    return {
        "input_sha256": hashlib.sha256((root / f"{case}.json").read_bytes()).hexdigest(),
        "full_result_equal": True,
        "status_counts": statuses,
        **({"target_handle": bindings[0]["best_target"]["handle"]} if handle else {}),
        "candidate_counts": sorted({b["evidence"]["candidate_count"] for b in bindings}),
        "candidates_returned": sum(len(b["candidate_targets"]) for b in bindings),
        "primitive_keys_returned": sum(
            c["primitive_key"] is not None for b in bindings for c in b["candidate_targets"]
        ),
        **stats,
        "speedup": round(stats["baseline"]["median_ms"] / stats["current"]["median_ms"], 3),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True, help="Trusted previous source directory")
    parser.add_argument("--cases", nargs="+", choices=CASES)
    parser.add_argument("--circles", type=int)
    parser.add_argument("--dimensions", type=int)
    parser.add_argument("--drawing-ir", type=Path, help="A single complete raw CAD-IR export instead of synthetic cases")
    parser.add_argument("--dimension-handle", help="Query one annotation by its native handle in --drawing-ir")
    parser.add_argument("--samples", type=int, default=5, help="Timed calls per case after one untimed warm-up")
    parser.add_argument("--output", type=Path, help="Also write the JSON report here")
    args = parser.parse_args()
    if args.samples < 3:
        parser.error("Use at least 3 timed samples.")
    if args.dimension_handle is not None and not args.drawing_ir:
        parser.error("--dimension-handle requires --drawing-ir.")
    drawing = None
    if args.drawing_ir:
        if any(option is not None for option in (args.cases, args.circles, args.dimensions)):
            parser.error("--drawing-ir cannot be combined with synthetic case options.")
        if args.output and args.output.resolve() == args.drawing_ir.resolve():
            parser.error("Choose a report path different from the source drawing export.")
        try:
            drawing = drawing_fixture(json.loads(args.drawing_ir.read_bytes()))
        except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
            parser.error(f"Invalid drawing export: {exc}")
        args.cases = ["drawing"]
        args.circles = sum(row["type"] == "AcDbCircle" for row in drawing)
        args.dimensions = sum("dimension" in row["type"].casefold() for row in drawing)
        if not args.dimensions:
            parser.error("The drawing has no native dimensions to compare.")
        if args.dimension_handle is not None:
            match = next((row for row in drawing if row["handle"].upper() == args.dimension_handle.upper()), None)
            if not match or "dimension" not in match["type"].casefold():
                parser.error("--dimension-handle must name a dimension in this drawing.")
            args.dimension_handle = match["handle"]
    else:
        args.cases = args.cases or list(CASES)
        args.circles = 250 if args.circles is None else args.circles
        args.dimensions = 24 if args.dimensions is None else args.dimensions
        if args.circles < 2 or args.dimensions < 1 or args.circles + args.dimensions > 100000:
            parser.error("Use at least 2 circles and 1 dimension, with at most 100000 entities.")
    if len(set(args.cases)) != len(args.cases):
        parser.error("List each case once.")
    baseline = args.baseline.resolve()
    if not (baseline / MODULE).is_file() or not (baseline / "pyproject.toml").is_file():
        parser.error("Expected a trusted source directory containing src/ and pyproject.toml.")
    with tempfile.TemporaryDirectory(prefix="cad-bind-") as temp:
        root = Path(temp)
        for case in args.cases:
            (root / f"{case}.json").write_bytes(_encode(drawing or fixture(case, args.circles, args.dimensions)))
        operation = "bind_dimension_to_geometry" if args.dimension_handle else "bind_all_dimensions"
        report = {
            "measurement": f"{operation} on independent local SQLite databases, full topology, no AutoCAD",
            "timing": "perf_counter_ns, one untimed warm-up, median of timed calls, excludes imports and fixture setup",
            "comparison": "Complete ordered ToolResult JSON compared byte-for-byte on every call",
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "platform": f"{platform.system()} {platform.machine()}",
            "circles": args.circles,
            "dimensions": args.dimensions,
            "samples": args.samples,
            "baseline": _run(root, "baseline", baseline, args),
            "current": _run(root, "current", Path(__file__).resolve().parents[1], args),
            "cases": {case: _compare(root, case, args.dimensions, args.dimension_handle) for case in args.cases},
        }
        if drawing:
            report["entities"] = len(drawing)
            report["input"] = "Complete raw entity export. Both SQLite databases regenerate full topology."
            report["operation"] = operation
            if args.dimension_handle:
                report["dimension_handle"] = args.dimension_handle
    output = json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output + "\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        _worker(json.load(sys.stdin.buffer))
    else:
        main()
