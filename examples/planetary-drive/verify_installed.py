"""Exercise both README examples using the installed Windows entry point on private DWGs.

Run with a new directory, no drawings open, and desktop AutoCAD idle. An
unrelated drawing or a failed check stops the test. Inspect any surviving
private document before closing it. Keep the output directory private.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
from importlib.metadata import version
import json
import math
from pathlib import Path
import re
import shutil
import sys
import sysconfig
import tomllib

from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client

# Also work with python -I. Only the client imports the drawing helpers.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from generate_demo import (  # noqa: E402
    CENTER,
    Drawing,
    FIELDS,
    FIXED,
    HOLES,
    NEW_DIAMETER,
    ROOT,
    SPEC,
    check_bindings,
    check_resize,
    require,
)

COUNT = 525
LABEL = "参考 REF <> ±0.1"
DIMENSION = "1EA"
MODERN = "2026-07-28"
SOURCE = Path(__file__).with_name("orbit-09.dwg")


def documented_request(markdown):
    """Parse the published samples without executing code or trusting an arbitrary executable."""
    setup, request = [json.loads(s) for s in re.findall(r"```json\n(.*?)\n```", markdown, re.S)]
    server = setup["mcpServers"]["best-cad-mcp"]
    sample = tomllib.loads(re.search(r"```toml\n(.*?)\n```", markdown, re.S)[1])["mcp_servers"]["best-cad-mcp"]
    require(server["command"] == sample["command"] == "cad-mcp", "Unexpected command.")
    require(sample["env"] == server["env"] and sample["env"]["CAD_MCP_TOOL_PROFILE"] == "agent", "Check profiles.")
    require(sample["env"]["CAD_MCP_WORKSPACE_ROOT"] == sample["cwd"], "Workspace mismatch.")
    require(request == {"spec": SPEC}, "Unexpected cover specification.")
    return request


def read_examples():
    requests = [documented_request((ROOT / name).read_text("utf8")) for name in ("README.md", "README.zh-CN.md")]
    require(requests[0] == requests[1], "Translated requests differ.")
    return requests[0]


@asynccontextmanager
async def installed(folder, report, profile="agent", mode=MODERN):
    exe = Path(sysconfig.get_path("scripts")) / "cad-mcp.exe"
    require(exe.is_file(), "Install the wheel in this environment first.")
    env = {
        "CAD_MCP_TOOL_PROFILE": profile,
        "CAD_MCP_WORKSPACE_ROOT": str(folder),
        "CAD_MCP_LOG_PATH": str(folder / "server.log"),
        "CAD_MCP_CONVERSATION_ID": "readme",
        "CAD_MCP_THREAD_ID": "cover",
        "PYTHONUTF8": "1",
    }
    params = StdioServerParameters(command=str(exe), args=[], cwd=folder, env=env)
    async with Client(stdio_client(params), mode=mode, read_timeout_seconds=120) as client:
        tools = (await client.list_tools()).tools
        require(len(tools) == (63 if profile == "agent" else 331), "Unexpected tool profile.")
        require(client.protocol_version == ("2025-11-25" if mode == "legacy" else MODERN), "Unexpected protocol.")
        if mode == "legacy":
            require(client.server_info.version == report["version"], "The executable belongs to another version.")
        cad = Drawing(client)
        report["runs"].append(
            {"profile": profile, "protocol": client.protocol_version, "tools": len(tools), "calls": cad.timeline}
        )
        require((await cad.call("check_runtime_environment", check_autocad=True))["ok"], "Runtime not ready.")
        if profile == "full":
            require((await cad.call("is_autocad_idle"))["is_quiescent"], "Waiting for input in AutoCAD.")
        yield cad


async def check_file(cad, expected=None):
    docs = await cad.call("list_open_documents")
    require(docs["success"] and docs["count"] == len(docs["documents"]) == int(expected is not None), "Check drawings.")
    if expected is not None:
        cad.active = expected
        info = await cad.inspect()
        require(info["entity_count"] == COUNT and info["units"] == 4, "Wrong drawing or units.")


@asynccontextmanager
async def opened(folder, report, source, dest=None, *, mode=MODERN):
    require(source.is_file() and source.resolve().parent == folder, "Expected a private copy.")
    async with installed(folder, report, mode=mode) as cad:
        await check_file(cad)
        await cad.call("open_drawing", filepath=str(source))
        await check_file(cad, source)
        yield cad
        if dest is not None:
            require(dest.parent == folder, "Unexpected output path.")
            await cad.save_as(dest)
    # Close is intentionally outside the 63 tools, so use a separate client.
    async with installed(folder, report, "full") as cad:
        path = dest or source
        await check_file(cad, path)
        await cad.call("close_drawing", filepath=str(path), save=False)
        cad.active = None
        await check_file(cad)


async def read_back(cad, bindings, diameter, label=""):
    circles = {}
    for role, handle in sorted(bindings.items()):
        obj = await cad.call("get_entity_properties", handle=handle)
        obj = obj.get("properties", obj)
        require(obj["handle"] == handle and obj["object_name"] == "AcDbCircle", role)
        require(obj["layer"] == SPEC["layer"] and obj["normal"] == [0, 0, 1], role)
        require(abs(2 * obj["radius"] - FIXED.get(role, diameter)) < 1e-7, role)
        require(math.dist(obj["center"], [*HOLES.get(role, CENTER), 0]) < 1e-7, role)
        circles[role] = {"handle": handle, "center": obj["center"], "diameter": obj["radius"] * 2}
    dim = await cad.call("get_dimension_measurement", handle=DIMENSION)
    require(dim["handle"] == DIMENSION and dim["text_override"] == label, dim)
    require(abs(dim["measurement"] - circles["bore"]["diameter"]) < 1e-7, dim)
    return {
        "circles": circles,
        "label": {k: dim[k] for k in ("handle", "measurement", "text_override", "text_position")},
    }


async def capture(cad, path):
    await cad.call("export_drawing_ir", filepath=str(path), sections=["entities"], include_raw=True)
    page = json.loads(path.read_bytes())["sections"]["entities"]
    require(page["count"] == page["total"] == len(page["items"]) == COUNT, "Incomplete entity export.")
    require(page["include_raw"] and not page["truncated"], "Missing raw entity data.")


def compare_exports(folder, expected):
    """Check all 525 model records before attempting the independent label edit."""

    def load(suffix):
        page = json.loads((folder / f"observed-{suffix}.json").read_bytes())["sections"]["entities"]
        by_handle = {item["handle"]: {k: item[k] for k in FIELDS} for item in page["items"]}
        require(len(by_handle) == len(page["items"]) == COUNT, "Missing or duplicate handle.")
        return by_handle

    before, after = load("09"), load("10")
    require(before.keys() == after.keys(), "A model handle was created or removed.")
    changed = sorted(h for h, first in before.items() if first != after[h])
    require(changed == sorted(expected), f"Unexpected changed handles {changed}")
    for handle in changed:
        old, new = before[handle], after[handle]
        radius = new["geometry"]["radius"]
        require(old["entity_type"] == "AcDbCircle", handle)
        require(abs(old["geometry"]["radius"] * 2 - SPEC["hole_diameter"]) < 1e-7, handle)
        require(abs(radius * 2 - NEW_DIAMETER) < 1e-7, handle)
        require({**old, "geometry": {**old["geometry"], "radius": radius}} == new, f"Non-radius change on {handle}.")
    return {"model_fields": list(FIELDS), "model_entities": len(before), "only_radius_changed": changed}


async def resize(cad, request, target, report):
    require(await cad.scan() == COUNT, "Incomplete scan.")
    original = (await cad.call("compile_cad_workflow", **request))["data"]
    require(original["status"] == "satisfied" and original["step_count"] == 0, "Unexpected starting state.")
    bindings = original["bindings"]
    check_bindings(bindings)
    targets = sorted(bindings[role] for role in HOLES)
    require(targets == [format(n, "X") for n in range(0x98, 0xA0)], "Unexpected targets.")
    report["before"] = await read_back(cad, bindings, SPEC["hole_diameter"])
    await capture(cad, cad.active.with_name("observed-09.json"))
    change = await cad.call(
        "compile_cad_workflow", spec=target, bindings=bindings, binding_id=original["binding_id"], compact=True
    )
    delta = change["data"]
    require(set(delta["changes"]["update"]) == HOLES.keys() and set(delta["changes"]["keep"]) == FIXED.keys(), delta)
    ref = delta["plan"]
    require(set(ref) == {"workflow_ref"}, "Expected a short reference.")
    require((await cad.call("validate_cad_plan", plan=ref))["ok"], "Invalid plan.")
    preview = (await cad.call("dry_run_cad_plan", plan=ref))["data"]
    check_resize(preview, bindings, report["before"]["circles"])
    for mode in ("show", "clear"):
        result = await cad.call("dry_run_cad_plan", plan=ref, target_display=mode)
        require(result["data"]["target_display"] == {"handles": targets, "mode": mode}, mode)
    action = "guide.08"
    edits = (await cad.call("execute_cad_plan", plan=ref, allow_modify=True, request_id=action))["data"]
    protection = edits["preservation_checks"]
    require(len(protection) == 3 and all(c["ok"] for c in protection + edits["final_checks"]), "Check failed.")
    receipt = (await cad.call("get_cad_plan_run", request_id=action))["data"]["run"]
    require(receipt["status"] == "completed" and receipt["completed_steps"] == 8, receipt)
    report["finished"] = {"steps": receipt["completed_steps"], "protected": len(protection), "targets": targets}
    report["after"] = await read_back(cad, bindings, NEW_DIAMETER)
    return bindings


async def verify(folder, report):
    request = read_examples()
    target = {**request["spec"], "hole_diameter": NEW_DIAMETER}
    original, revised, annotated, cleared = [
        folder / s for s in ("示例 Ø9.dwg", "改孔 Ø10.dwg", "直径标注.dwg", "恢复自动文字.dwg")
    ]
    async with installed(folder, report, "full") as cad:
        await check_file(cad)
    shutil.copyfile(SOURCE, original)
    async with opened(folder, report, original, revised) as cad:
        bindings = await resize(cad, request, target, report)
    async with opened(folder, report, revised, annotated, mode="legacy") as cad:
        require(await cad.scan() == COUNT, "Incomplete rescan.")
        check = (await cad.call("compile_cad_workflow", spec=target))["data"]
        require(check["status"] == "satisfied" and check["step_count"] == 0 and check["bindings"] == bindings, check)
        report["remaining"] = check["step_count"]
        report["reopened"] = await read_back(cad, bindings, NEW_DIAMETER)
        await capture(cad, folder / "observed-10.json")
        report.update(compare_exports(folder, report["finished"]["targets"]))
        await cad.call("set_dimension_text_override", handle=DIMENSION, text=LABEL)
        report["annotation"] = await read_back(cad, bindings, NEW_DIAMETER, LABEL)
    async with opened(folder, report, annotated, cleared) as cad:
        report["annotation_reopened"] = await read_back(cad, bindings, NEW_DIAMETER, LABEL)
        await cad.call("set_dimension_text_override", handle=DIMENSION, text="")
        report["cleared"] = await read_back(cad, bindings, NEW_DIAMETER)
    async with opened(folder, report, cleared) as cad:
        report["cleared_reopened"] = await read_back(cad, bindings, NEW_DIAMETER)
    for stage in ("after", "reopened", "annotation", "annotation_reopened", "cleared", "cleared_reopened"):
        for role, row in report["before"]["circles"].items():
            require(row["center"] == report[stage]["circles"][role]["center"], f"Moved {role} at {stage}.")
    require(sha256(original.read_bytes()).hexdigest() == report["original_sha256"], "Initial copy changed.")
    report["ok"] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    folder = parser.parse_args().output_dir.resolve()
    installed_version = version("best-cad-mcp")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf8"))["project"]
    require(project["version"] == installed_version, "Install the matching version first.")
    folder.mkdir(parents=True, exist_ok=False)
    report = {
        "runs": [],
        "version": installed_version,
        "sdk": version("mcp"),
        "original_sha256": sha256(SOURCE.read_bytes()).hexdigest(),
        "ok": False,
    }
    try:
        asyncio.run(verify(folder, report))
    finally:
        (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    print("Reopened both label states, with all centers preserved and no edits pending.")


if __name__ == "__main__":
    main()
