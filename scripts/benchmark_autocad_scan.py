"""Compare standard scans of a private P-018 copy through the in-process MCP client.

Start AutoCAD with no documents open. Round zero warms both modes. The remaining
rounds alternate which mode goes first. Only timings and digests leave the workspace.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import nullcontext
from hashlib import sha256
from importlib.metadata import version
import json
import logging
import os
from pathlib import Path
import platform
import shutil
from statistics import median
import sys
import tempfile
from time import perf_counter_ns
from unittest import mock

SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parents[1]
DEMO = ROOT / "examples/planetary-drive"
MODEL = DEMO / "orbit-09.dwg"
COUNT = 525
PROTOCOL = "2026-07-28"
MODES = ("base", "cache")
sys.path[:0] = [str(ROOT), str(DEMO)]

from generate_demo import Client, Drawing, require  # noqa: E402


def digest(value):
    # Keep list and field order, including every raw entity and geometry field.
    return sha256(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def source_hashes():
    sources = (
        SCRIPT,
        DEMO / "generate_demo.py",
        ROOT / "scripts/verify_design_workflow.py",
        ROOT / "src/scan_dispatch.py",
        ROOT / "src/cad_controller.py",
        ROOT / "src/cad_tools/query_tools.py",
        ROOT / "src/cad_understanding/ir_builder.py",
        ROOT / "src/cad_understanding/ir_query.py",
    )
    return {p.relative_to(ROOT).as_posix(): sha256(p.read_text(encoding="utf8").encode()).hexdigest() for p in sources}


async def require_empty(cad):
    listing = await cad.call("list_open_documents")
    require(listing["success"] and listing["count"] == 0 and listing["documents"] == [], "Close all drawings first.")


async def measure(cad, ctrl, mode):
    from src import cad_controller, scan_dispatch

    scan = ctrl.scan_model_space
    dispatch = scan_dispatch.PageDispatch
    require("scan_model_space" not in vars(ctrl) and cad_controller.PageDispatch is dispatch, "Unexpected scan hooks.")
    pages, results = [], []

    # Observe the original objects in both arms without touching any property reads.
    def observe_page(*args, **kwargs):
        page = dispatch(*args, **kwargs)
        pages.append(page)
        return page

    def timed(*args, **kwargs):
        start = perf_counter_ns()
        record = scan(*args, **kwargs)
        results.append((record, (perf_counter_ns() - start) / 1e6))
        return record

    cad_controller.PageDispatch = observe_page
    ctrl.scan_model_space = timed
    try:
        with mock.patch.object(dispatch, "supported", False) if mode == "base" else nullcontext():
            require(await cad.scan() == COUNT, "Incomplete scan.")
    finally:
        del ctrl.scan_model_space
        cad_controller.PageDispatch = dispatch
    require(len(results) == len(pages) == 1, "Expected exactly one controller scan and page.")
    record, elapsed = results[0]
    hits = pages[0].hits
    require(hits == 0 if mode == "base" else 0 < hits <= COUNT, "Unexpected accelerated entity count.")
    require(cad.timeline[-1]["tool"] == "scan_all_entities", "Missing MCP timing.")
    return record, {"controller_ms": round(elapsed, 2), "mcp_ms": cad.timeline[-1]["ms"], "hits": hits}


async def verify(cad, record, filepath):
    entities = record["entities"]
    require(len(entities) == COUNT and not record.get("warning") and not record["truncated"], "Partial scan.")
    index = [[e["index"], e["handle"]] for e in entities]
    require(all(i == pos for pos, (i, _) in enumerate(index)), "Model space index mismatch.")
    handles = sorted(handle.upper() for _, handle in index)
    require(len(set(handles)) == COUNT and all(handles), "Missing or duplicate handle.")
    await cad.call("export_drawing_ir", filepath=str(filepath), sections=["entities"], include_raw=True)
    page = json.loads(filepath.read_bytes())["sections"]["entities"]
    items = page["items"]
    require(page["include_raw"] and not page["truncated"] and page["count"] == page["total"] == COUNT, "Partial IR.")
    require([e["handle"] for e in items] == handles, "IR handle order or membership changed.")
    return {"index_sha256": digest(index), "raw_sha256": digest(record), "ir_sha256": digest(items)}


async def compare(cad, ctrl, workspace, report, out):
    require((await cad.call("check_runtime_environment", check_autocad=True))["ok"], "Runtime check failed.")
    require((await cad.call("is_autocad_idle"))["is_quiescent"], "AutoCAD is busy.")
    await require_empty(cad)
    path = workspace / "timing.dwg"
    shutil.copyfile(MODEL, path)
    require(sha256(path.read_bytes()).hexdigest() == report["model_sha256"], "Model copy differs.")
    await cad.call("open_drawing", filepath=str(path))
    cad.active = path
    rows = report["observations"]
    try:
        info = await cad.inspect()
        require(info["units"] == 4 and info["entity_count"] == COUNT, "Unexpected P-018 model.")
        for rnd in range(report["samples"] + 1):
            for mode in MODES if rnd % 2 == 0 else reversed(MODES):
                record, timings = await measure(cad, ctrl, mode)
                hashes = await verify(cad, record, workspace / f"{rnd}-{mode}.json")
                for field, value in hashes.items():
                    require(not rows or value == rows[0][field], f"Changed {field} in round {rnd}, mode {mode}.")
                row = {"mode": mode, "round": rnd, **timings, **hashes}
                rows.append(row)
                print(row, flush=True)
                (out / "trials.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
    finally:
        require((await cad.inspect())["entity_count"] == COUNT, "The drawing changed. Inspect it before closing.")
        await cad.call("close_drawing", filepath=str(path), save=False)
        cad.active = None
        await require_empty(cad)
    for field in ("controller_ms", "mcp_ms"):
        report[field] = {m: median(r[field] for r in rows if r["round"] and r["mode"] == m) for m in MODES}
        print(field, report[field])


async def run(workspace, out, samples):
    from src import scan_dispatch, server

    require(Path(server.db.db_path).resolve().is_relative_to(workspace), "Isolated workspace required.")
    require(scan_dispatch.PageDispatch.supported, "This runtime does not support the scan cache.")
    report = {
        "version": server.mcp.version,
        "python": platform.python_version(),
        "pywin32": version("pywin32"),
        "mcp": version("mcp"),
        "protocol": PROTOCOL,
        "method": "In-process MCP standard scan. Only base disables PageDispatch. IR export is outside both timers.",
        "summary": "controller_ms and mcp_ms are medians by mode excluding warm-up round 0.",
        "index": "Ordered model-space [index, handle] pairs.",
        "samples": samples,
        "entities": COUNT,
        "source_sha256_lf": source_hashes(),
        "model_sha256": sha256(MODEL.read_bytes()).hexdigest(),
        "observations": [],
    }
    async with Client(server.mcp, mode=PROTOCOL, raise_exceptions=True, read_timeout_seconds=1800) as client:
        await compare(Drawing(client), server.ctrl, workspace, report, out)
    (out / "timings.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True, help="A new directory outside the checkout")
    parser.add_argument("--samples", type=int, default=5, help="Measured rounds per mode (default 5)")
    args = parser.parse_args()
    out = args.output_dir.resolve()
    if args.samples < 1 or out.is_relative_to(ROOT) or out.exists():
        parser.error("Use a positive sample count and a new output directory outside the checkout.")
    out.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="cad-scan-") as tmp:
        workspace = Path(tmp).resolve()
        os.environ.update(
            CAD_MCP_WORKSPACE_ROOT=str(workspace),
            CAD_MCP_LOG_PATH=str(workspace / "scan.log"),
            CAD_MCP_LOG_LEVEL="WARNING",
            CAD_MCP_TOOL_PROFILE="full",
            CAD_MCP_TOOLS_INCLUDE="",
            CAD_MCP_TOOLS_EXCLUDE="",
        )
        try:
            asyncio.run(run(workspace, out, args.samples))
        finally:
            logging.shutdown()


if __name__ == "__main__":
    main()
