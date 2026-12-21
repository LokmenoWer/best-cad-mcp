"""Measure a paged MCP read and a batch of dimension bindings without starting AutoCAD."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch


def line_rows(count: int) -> list[dict]:
    return [
        {
            "handle": f"{i + 1:X}",
            "type": "AcDbLine",
            "name": "Line",
            "geometry": {"start_point": [i, 0, 0], "end_point": [i, 1, 0]},
            "bbox": (i, 0, i, 1),
        }
        for i in range(count)
    ]


async def measure_read(server, count: int, page_size: int) -> list[dict]:
    from mcp import Client

    rows = line_rows(count)
    results = []
    async with Client(server.mcp, raise_exceptions=True, mode="2026-07-28") as client:
        for detail in ("summary", "full"):
            if server.db.upsert_entities_batch(rows, topology_detail=detail) != count:
                raise RuntimeError("Failed to seed the line cache.")
            start = time.perf_counter()
            result = await client.call_tool("build_drawing_ir", {"entity_limit": page_size})
            elapsed = time.perf_counter() - start
            if result.is_error:
                raise RuntimeError(result.content[0].text)
            ir = result.structured_content["result"]["data"]["drawing_ir"]
            page = ir["sections"]["entities"]
            results.append(
                {
                    "cache_topology": detail,
                    "total": ir["drawing"]["counts"]["entities"],
                    "page_size": len(page["items"]),
                    "next_offset": page["next_offset"],
                    "sections": list(ir["sections"]),
                    "result_bytes": len(result.model_dump_json(exclude_none=True, by_alias=True).encode("utf-8")),
                    "read_ms": round(1000 * elapsed, 2),
                }
            )
    return results


def measure_bindings(root: Path) -> dict:
    from src.cad_database import CADDatabase
    from src.cad_understanding.dimension_binding import bind_all_dimensions

    db = CADDatabase(str(root / "bindings.db"))
    rows = [
        {
            "handle": f"{i + 1:X}",
            "type": "AcDbCircle",
            "name": "Circle",
            "geometry": {"center": [i * 11, 0, 0], "radius": 5},
            "bbox": (i * 11 - 5, -5, i * 11 + 5, 5),
        }
        for i in range(250)
    ]
    rows.extend(
        {
            "handle": f"{i + 1001:X}",
            "type": "AcDbRadialDimension",
            "name": "RadialDimension",
            "geometry": {"measurement": 5, "text_override": "R5"},
            "bbox": (i * 11 - 2, -2, i * 11 + 8, 8),
        }
        for i in range(8)
    )
    if db.upsert_entities_batch(rows, topology_detail="full") != len(rows):
        raise RuntimeError("Failed to seed the dimension cache.")
    connect = db._conn
    opened = 0

    @contextmanager
    def counted():
        nonlocal opened
        opened += 1
        with connect() as connection:
            yield connection

    with patch.object(db, "_conn", counted):
        start = time.perf_counter()
        result = bind_all_dimensions(db)
        elapsed = time.perf_counter() - start
    if not result["ok"]:
        raise RuntimeError(result["message"])
    data = result["data"]
    return {
        "circles": 250,
        "dimensions": 8,
        "connections": opened,
        "status": data["status_counts"],
        "top_candidates": [(item["best_target"] or {}).get("handle") for item in data["bindings"]],
        "binding_ms": round(1000 * elapsed, 2),
    }


def verify(report: dict, count: int, page_size: int) -> None:
    # Timing is informational. Only deterministic payload, coverage and connection budgets gate CI.
    expected = min(count, page_size)
    for result in report["reads"]:
        if (
            result["total"] != count
            or result["page_size"] != expected
            or result["next_offset"] != (expected if expected < count else None)
            or set(result["sections"]) != {"overview", "entities"}
            or result["result_bytes"] > 12288 + 2048 * expected
        ):
            raise SystemExit(f"Unexpected MCP page or payload: {result}")
    bindings = report["bindings"]
    if (
        bindings["connections"] != 1
        or bindings["status"].get("ambiguous") != 8
        or bindings["top_candidates"] != [f"{i + 1:X}" for i in range(8)]
    ):
        raise SystemExit(f"Unexpected bindings or connection count: {bindings}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entities", type=int, default=5000, help="Number of synthetic lines")
    parser.add_argument("--page-size", type=int, default=10)
    parser.add_argument("--verify", action="store_true", help="Check coverage, payload and connection budgets")
    args = parser.parse_args()
    if args.entities < 1 or not 1 <= args.page_size <= 100000:
        parser.error("Use a positive line count and a page size between 1 and 100000.")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix="cad-mcp-bench-") as temp:
        root = Path(temp)
        os.environ.update(
            CAD_MCP_WORKSPACE_ROOT=temp,
            CAD_MCP_LOG_PATH=str(root / "benchmark.log"),
            CAD_MCP_LOG_LEVEL="CRITICAL",
            CAD_MCP_TOOL_PROFILE="agent",
            CAD_MCP_TOOLS_INCLUDE="",
            CAD_MCP_TOOLS_EXCLUDE="",
            CAD_MCP_RUN_LIVE="0",
        )
        try:
            from src import server

            if not Path(server.db.db_path).resolve().is_relative_to(root.resolve()):
                raise RuntimeError("The benchmark requires an isolated workspace.")
            report = {
                "reads": asyncio.run(measure_read(server, args.entities, args.page_size)),
                "bindings": measure_bindings(root),
            }
            print(json.dumps(report, indent=2))
            if args.verify:
                verify(report, args.entities, args.page_size)
        finally:
            logging.shutdown()


if __name__ == "__main__":
    main()
