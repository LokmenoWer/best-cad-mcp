"""Capture or check tools/list in a fresh, isolated stdio server per profile.

Use --save <temporary file> before editing and --compare <same file> afterwards.
Snapshots are local review material, not release assets or pytest dependencies.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from importlib.metadata import version
from pathlib import Path
import sys
import tempfile

from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parents[1]


def semantic(schema):
    if isinstance(schema, dict):
        return {k: semantic(v) for k, v in schema.items() if k not in {"description", "title"} or isinstance(v, dict)}
    if isinstance(schema, list):
        return [semantic(item) for item in schema]
    return schema


async def capture(profile: str):
    with tempfile.TemporaryDirectory(prefix="cad-contract-") as root:
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "src.server"], cwd=ROOT,
            env={"CAD_MCP_TOOL_PROFILE": profile, "CAD_MCP_TOOLS_INCLUDE": "", "CAD_MCP_TOOLS_EXCLUDE": "",
                 "CAD_MCP_RUN_LIVE": "0", "CAD_MCP_LOG_LEVEL": "CRITICAL",
                 "CAD_MCP_WORKSPACE_ROOT": root, "CAD_MCP_LOG_PATH": str(Path(root) / "log")},
        )
        async with Client(stdio_client(params), mode="2026-07-28", read_timeout_seconds=60) as client:
            tools = (await client.list_tools()).tools
            ok = await client.call_tool("validate_cad_plan", {"plan": {"steps": [
                {"op": "draw_line", "args": {"start_x": 0, "start_y": 0, "end_x": 2, "end_y": 1}}
            ]}})
            bad = await client.call_tool("validate_cad_plan", {"plan": {"steps": []}})
            if ok.is_error or not bad.is_error:
                raise ValueError(f"{profile} failed its offline call checks")
    contracts = {
        t.name: {"input": semantic(t.input_schema), "order": list(t.input_schema.get("properties", {})),
                 "output": semantic(t.output_schema), "annotations": t.annotations.model_dump(by_alias=True)}
        for t in tools
    }
    if len(contracts) != len(tools):
        raise ValueError(f"Duplicate tool in {profile}")
    digest = hashlib.sha256("\n".join(sorted(contracts)).encode()).hexdigest()
    print(profile, len(contracts), digest)
    return contracts


def check(before, after):
    if before["sdk"] != after["sdk"] or before["python"] != after["python"]:
        raise ValueError("Compare in the same Python and MCP environment")
    errors = []
    for profile, old in before["profiles"].items():
        new = after["profiles"][profile]
        if old.keys() != new.keys():
            errors.append((profile, sorted(old.keys() ^ new.keys())))
        for name in old.keys() & new.keys():
            a, b = old[name], new[name]
            if a == b:
                continue
            extra = b["order"][len(a["order"]):]
            if extra:
                print(profile, name, "added", extra)
                b["order"] = b["order"][:len(a["order"])]
                for key in extra:
                    field = b["input"]["properties"].pop(key)
                    if "default" not in field or key in b["input"].get("required", []):
                        errors.append((profile, name, key))
            if a != b:
                errors.append((profile, name, [key for key in a if a[key] != b[key]]))
    if errors:
        raise SystemExit(f"Breaking changes: {errors}")


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--save", type=Path)
    mode.add_argument("--compare", type=Path)
    args = parser.parse_args()
    data = {"sdk": version("mcp"), "python": sys.version, "profiles": {}}
    for profile in ("agent", "lean", "core", "full"):
        data["profiles"][profile] = await capture(profile)
    if args.save:
        args.save.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    else:
        check(json.loads(args.compare.read_text(encoding="utf-8")), data)


if __name__ == "__main__":
    asyncio.run(main())
