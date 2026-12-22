"""Compare SQLite index choices on a paged CAD-IR file export through MCP stdio.

Run with --samples 3 to alternate both variants on the same local database.
No DWG, AutoCAD instance or network service is needed.
"""

from __future__ import annotations

import argparse
import asyncio
from hashlib import sha256
from importlib.metadata import version
import json
import logging
from math import gcd
import os
from pathlib import Path
import platform
import sqlite3
from statistics import median
import sys
import tempfile
from time import perf_counter_ns

from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client


SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parents[1]
PROTOCOL = "2026-07-28"
sys.path.insert(0, str(ROOT))


def entity(i: int) -> dict:
    x, y = (i % 503) * 8, (i // 503) * 8
    layer = "M-RARE" if i in {104, 9100, 50002, 71188, 99998} else ("M-BASE", "M-PIN", "M-COVER")[i % 3]
    item = {"handle": f"{0xF000 + i:X}", "layer": layer, "color": 1 + i % 7, "linetype": "ByLayer"}
    if i % 4 == 1:
        item.update(
            name="Circle",
            type="AcDbCircle",
            bbox=[x, y, x + 4, y + 4],
            geometry={"center": [x + 2, y + 2, 0], "normal": [0, 0, 1], "radius": 2},
        )
    else:
        item.update(
            name="Line",
            type="AcDbLine",
            bbox=[x, y, x + 3, y + 4],
            geometry={"start_point": [x, y, 0], "end_point": [x + 3, y + 4, 0], "length": 5},
        )
    return item


def seed(root, count):
    from src.cad_database import CADDatabase
    from src.scan_state import ScanPage

    db = CADDatabase()
    if not Path(db.db_path).resolve().is_relative_to(root):
        raise RuntimeError("Isolated workspace required.")
    options = {
        "derive_topology": False,
        "topology_detail": "none",
        "detail_level": "standard",
        "include_bounding_boxes": True,
        "capture_visual_geometry": True,
    }
    # A permutation keeps handle order independent of storage order.
    stride = 7919 if gcd(count, 7919) == 1 else count - 1
    scan_id = None
    for offset in range(0, count, 5000):
        page = [entity((i * stride + 17) % count) for i in range(offset, min(count, offset + 5000))]
        receipt = {}
        scan = ScanPage(count, offset, len(page), len(page), options, "replace", scan_id)
        saved = db.upsert_entities_batch(
            page, derive_topology=False, derive_bbox=False, topology_detail="none", scan=scan, scan_receipt=receipt
        )
        if saved != len(page) or receipt["saved"] != offset + saved:
            raise RuntimeError("Incomplete fixture.")
        scan_id = receipt["scan_id"]
    return scan_id


def verify_file(path, meta, expected):
    raw = path.read_bytes()
    payload = json.loads(raw)
    page = payload["sections"]["entities"]
    if meta["size_bytes"] != len(raw) or meta["manifest"] != payload["manifest"]:
        raise RuntimeError("File and export receipt disagree.")
    info = meta["pages"]["entities"]
    if any(page[k] != v for k, v in info.items()) or len(page["items"]) != len(expected):
        raise RuntimeError("Inconsistent page counts.")
    for handle, row in zip(expected, page["items"], strict=True):
        ref = entity(int(handle, 16) - 0xF000)
        actual = (row["handle"], row["entity_type"], row["layer"], row["bbox"]["min"] + row["bbox"]["max"])
        if actual != (handle, ref["type"], ref["layer"], ref["bbox"]):
            raise RuntimeError(f"Different order or entity at {handle}.")
    # The timestamp is the only expected difference within this run.
    del payload["generated_at"]
    digest = sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return digest


async def run(root, env, index, expected, size, scan_id):
    params = StdioServerParameters(
        command=sys.executable, args=["-I", str(SCRIPT), "--serve", index], cwd=ROOT, env=env
    )
    elapsed, digests, sizes = [], [], []
    async with Client(stdio_client(params), mode=PROTOCOL, read_timeout_seconds=180) as client:
        await client.list_tools()
        for offset in range(0, len(expected), size):
            path = root / "page.json"
            args = {
                "filepath": str(path),
                "sections": ["entities"],
                "entity_limit": size,
                "entity_offset": offset,
                "expected_scan_id": scan_id,
            }
            start = perf_counter_ns()
            call = await client.call_tool("export_drawing_ir", args)
            elapsed.append(round((perf_counter_ns() - start) / 1e6, 3))
            if call.is_error:
                raise RuntimeError(str(call.content)[:400])
            meta = call.structured_content["result"]["data"]
            cursor = offset + size if offset + size < len(expected) else None
            info = meta["pages"]["entities"]
            if (info["offset"], info["next_offset"], info["total"]) != (offset, cursor, len(expected)):
                raise RuntimeError("Invalid continuation.")
            if not meta["scan"]["complete"] or meta["scan"]["scan_id"] != scan_id:
                raise RuntimeError("The scan changed during export.")
            digests.append(verify_file(path, meta, expected[offset : offset + size]))
            sizes.append(meta["size_bytes"])
    return {"index": index, "pages_ms": elapsed, "total_ms": round(sum(elapsed), 3), "bytes": sizes}, digests


async def compare(root, args):
    env = dict(
        CAD_MCP_WORKSPACE_ROOT=str(root),
        CAD_MCP_LOG_PATH=str(root / "check.log"),
        CAD_MCP_WORKSPACE_ID="offline-ir-pages",
        CAD_MCP_DRAWING_NAME="large.dwg",
        CAD_MCP_CONVERSATION_ID="pagination-assay",
        CAD_MCP_THREAD_ID="page-continuation",
        CAD_MCP_TOOL_PROFILE="agent",
        CAD_MCP_LOG_LEVEL="CRITICAL",
        CAD_MCP_RUN_LIVE="0",
    )
    os.environ.update(env)
    scan_id = seed(root, args.entities)
    expected = sorted(f"{0xF000 + i:X}" for i in range(args.entities))
    reference, trials = None, []
    for i in range(args.samples):
        for mode in ("scope", "default") if i % 2 == 0 else ("default", "scope"):
            row, digests = await run(root, env, mode, expected, args.page_size, scan_id)
            if reference is not None and digests != reference:
                raise RuntimeError("Exported contents changed between variants.")
            reference = digests
            trials.append(row)
    medians = {}
    for name in ("scope", "default"):
        rows = [r for r in trials if r["index"] == name]
        medians[name] = {
            "total_ms": median(r["total_ms"] for r in rows),
            "last_page_ms": median(r["pages_ms"][-1] for r in rows),
        }
    return {
        "method": "Same shuffled cache via local MCP stdio. Times include file writes and exclude setup and comparison.",
        "change": "Force idx_entities_scope for whole-drawing aggregates vs SQLite default index selection.",
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "mcp": version("mcp"),
        "protocol": PROTOCOL,
        "entities": args.entities,
        "page_size": args.page_size,
        "topology": "none",
        "ordered_handles_sha256": sha256("".join(h + "\n" for h in expected).encode()).hexdigest(),
        "every_handle_type_layer_bbox_checked": True,
        "equal_excluding_generated_at": True,
        "trials": trials,
        "medians": medians,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--entities", type=int, default=100001)
    parser.add_argument("--page-size", type=int, default=50000)
    parser.add_argument("--serve", choices=["scope", "default"], help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve:
        from src import server
        from src.cad_understanding import ir_query

        if args.serve == "default":
            ir_query._DRAWING_ENTITIES = "cad_entities e"
        server.main()
        return
    if args.samples < 1 or args.entities < 1 or not 1 <= args.page_size <= 100000:
        parser.error("Samples and entities must be positive. Use a page size of 1–100000.")
    with tempfile.TemporaryDirectory(prefix="cad-export-") as folder:
        try:
            result = asyncio.run(compare(Path(folder).resolve(), args))
            print(json.dumps(result, indent=2))
        finally:
            logging.shutdown()


if __name__ == "__main__":
    main()
