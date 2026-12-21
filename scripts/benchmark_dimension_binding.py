"""Compare complete bind_all_dimensions responses from two trusted local source trees.

Example: python scripts/benchmark_dimension_binding.py --baseline PATH --output results.json
PATH must contain src/ and pyproject.toml. The benchmark imports Python from it.
No Git commands, downloads, MCP server or AutoCAD session are needed.
"""

from __future__ import annotations

import argparse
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
        result = _measure(db, dimension_binding.bind_all_dimensions, settings["samples"], root / f"{case}.result")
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
    settings = {"source": str(source), "label": label, "samples": args.samples, "cases": args.cases}
    subprocess.run(
        [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker"],
        cwd=output,
        env=env,
        input=_encode(settings),
        check=True,
        stdout=subprocess.DEVNULL,
    )
    return json.loads((output / "source.json").read_bytes())


def _compare(root: Path, case: str, dimensions: int) -> dict:
    original = (root / "baseline" / f"{case}.result").read_bytes()
    if original != (root / "current" / f"{case}.result").read_bytes():
        raise RuntimeError(f"{case} complete ToolResults differ. No speed comparison published.")
    data = json.loads(original)["data"]
    bindings = data["bindings"]
    if len(bindings) != dimensions or any(not b["best_target"] for b in bindings):
        raise RuntimeError("Incomplete dimensional bindings.")
    stats = {label: json.loads((root / label / f"{case}.json").read_bytes()) for label in ("baseline", "current")}
    return {
        "input_sha256": hashlib.sha256((root / f"{case}.json").read_bytes()).hexdigest(),
        "full_result_equal": True,
        "status_counts": data["status_counts"],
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
    parser.add_argument("--cases", nargs="+", choices=CASES, default=list(CASES))
    parser.add_argument("--circles", type=int, default=250)
    parser.add_argument("--dimensions", type=int, default=24)
    parser.add_argument("--samples", type=int, default=5, help="Timed calls per case after one untimed warm-up")
    parser.add_argument("--output", type=Path, help="Also write the JSON report here")
    args = parser.parse_args()
    if args.circles < 2 or args.dimensions < 1 or args.circles + args.dimensions > 100000 or args.samples < 3:
        parser.error("Use at least 2 circles, 1 dimension and 3 samples, with at most 100000 entities.")
    if len(set(args.cases)) != len(args.cases):
        parser.error("List each case once.")
    baseline = args.baseline.resolve()
    if not (baseline / MODULE).is_file() or not (baseline / "pyproject.toml").is_file():
        parser.error("Expected a trusted source directory containing src/ and pyproject.toml.")
    with tempfile.TemporaryDirectory(prefix="cad-bind-") as temp:
        root = Path(temp)
        for case in args.cases:
            (root / f"{case}.json").write_bytes(_encode(fixture(case, args.circles, args.dimensions)))
        report = {
            "measurement": "bind_all_dimensions on independent local SQLite databases, full topology, no AutoCAD",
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
            "cases": {case: _compare(root, case, args.dimensions) for case in args.cases},
        }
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
